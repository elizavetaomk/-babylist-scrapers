from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.mamasandpapas.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Mamas & Papas"
BRAND_DEFAULT = "Mamas & Papas"


def resize_shopify_image(url):
    """Requests a smaller rendition from Shopify's CDN instead of the
    full-size original — product cards only ever display these at a few
    hundred px wide, but the raw CDN URL can be 300-800KB+ per image."""
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


# Mamas & Papas is a multi-brand nursery superstore (own-brand plus Bugaboo,
# Cybex, Maxi Cosi, iCandy, Joie, Nuna, Doona and others) — Shopify's
# product_type is the cleanest signal for category, matching the same
# convention already used across the other scrapers in this repo. Pure
# clothing lines (outfits, rompers, jackets, swimwear etc.) are deliberately
# left out — BabyList doesn't carry a clothing category at all.
PRODUCT_TYPE_MAP = {
    # Pushchairs / travel systems
    "Pushchairs":              ("Pushchairs", None),
    "Buggies":                 ("Pushchairs", None),
    "Twin Buggies":            ("Pushchairs", None),
    "Carrycots":               ("Pushchairs", "Carrycots"),
    "Carrycot Stands":         ("Pushchairs", "Carrycots"),
    "Carrycot Stand":          ("Pushchairs", "Carrycots"),
    "Footmuffs":               ("Pushchairs", "Footmuffs"),
    "Pramsuits":               ("Pushchairs", "Footmuffs"),
    # Low-value pushchair add-ons (adaptors, liners, raincovers, sunshades,
    # parasols, seat units, cup/phone holders, buggyboards) are deliberately
    # left unmapped so they're skipped — cheap, no one compares prices on
    # them, and they bloated the catalogue for no real benefit. Footmuffs are
    # the one exception: they have their own buying guide.

    # Car seats
    "Baby Car Seats":          ("Car Seats", None),
    "Baby-Toddler Car Seats":  ("Car Seats", None),
    "Toddler Car Seats":       ("Car Seats", None),
    "Toddler-Child Car Seats": ("Car Seats", None),
    "Every Stage Car Seats":   ("Car Seats", None),
    "Junior & Child Car Seats": ("Car Seats", None),
    "Car Seats":               ("Car Seats", None),
    "Bases":                   ("Car Seats", "Base"),
    "Booster Seats":           ("Car Seats", "Booster Seats"),
    "Car Seat Liners":         ("Car Seats", "Accessories"),
    "Seat Protectors":         ("Car Seats", "Accessories"),

    # Baby carriers
    "Baby Carriers":           ("Baby Carriers", None),

    # Travel cots
    "Travel Cots":             ("Travel Cots", None),
    "Travel Cot Sheets":       ("Travel Cots", "Accessories"),

    # High chairs
    "Highchairs":              ("High Chairs", None),
    "Highchair Toys":          ("High Chairs", "Accessories"),

    # Kids furniture — cribs, cots, moses baskets, bedding
    "Cotbeds":                 ("Kids Furniture", "Cribs & Cots"),
    # Despite the site's own category name saying "Bundles", these three
    # were mapped to the same subcategory as a single cotbed/basket — found
    # 2026-11-02 via a user report: a "Wedmore Cotbed Range with Premium
    # Dual Core Mattress (5 Pieces)" (cotbed + wardrobe + dresser/changer +
    # mattress) showed subcategory "Cribs & Cots" instead of "Bundle", same
    # treatment "Furniture Sets" below already gets correctly.
    "Cotbed Bundles":          ("Kids Furniture", "Bundle"),
    "Small Cotbed Bundles":    ("Kids Furniture", "Bundle"),
    "Small Cotbeds":           ("Kids Furniture", "Cribs & Cots"),
    "Cots":                    ("Kids Furniture", "Cribs & Cots"),
    "Bedside Sleeping":        ("Kids Furniture", "Bedside Cribs"),
    "Moses Baskets":           ("Kids Furniture", "Moses Baskets"),
    "Moses Basket Stands":     ("Kids Furniture", "Crib Accessories"),
    "Moses Basket Bundles":    ("Kids Furniture", "Bundle"),
    "Moses Basket Sheets":     ("Kids Furniture", "Crib Bedding"),
    "Moses Basket Bedding":    ("Kids Furniture", "Crib Bedding"),
    "Cradle":                  ("Kids Furniture", "Moses Baskets"),
    "Baby Nests":              ("Kids Furniture", "Crib Accessories"),
    "Bed Safety Rails":        ("Kids Furniture", "Crib Accessories"),
    "Dressers & Changers":     ("Kids Furniture", "Changing Tables & Dressers"),
    "Wardrobes":               ("Kids Furniture", "Wardrobes"),
    "Furniture Sets":          ("Kids Furniture", "Bundle"),
    "Cotbed Sheets":           ("Kids Furniture", "Crib Bedding"),
    "Cotbed Mattresses":       ("Kids Furniture", "Crib Bedding"),
    "Cot Mattresses":          ("Kids Furniture", "Crib Bedding"),
    "Cot Sheets":              ("Kids Furniture", "Crib Bedding"),
    "Crib Mattresses":         ("Kids Furniture", "Crib Bedding"),
    "Crib Sheets":             ("Kids Furniture", "Crib Bedding"),
    "Mattress Protectors":     ("Kids Furniture", "Crib Bedding"),
    "Mattress & Protector Bundle": ("Kids Furniture", "Crib Bedding"),
    "Quilts & Coverlets":      ("Kids Furniture", "Crib Bedding"),
    "Sheets":                  ("Kids Furniture", "Crib Bedding"),
    "Bedding Sets":            ("Kids Furniture", "Crib Bedding"),
    "Nursing Chairs":          ("Kids Furniture", "Nursing Chairs"),
    "Nursing Chair Sets":      ("Kids Furniture", "Nursing Chairs"),
    "Safety Gates":            ("Kids Furniture", "Safety Gates"),
    "Step Up Stools":          ("Kids Furniture", None),
    "Wall Art & Wallpaper":    ("Kids Furniture", "Nursery Decor"),
    "Photo Frame":             ("Kids Furniture", "Nursery Decor"),
    "Night Lights":            ("Kids Furniture", "Nursery Decor"),
    "Dreampod Sleep Bags & Swaddling": ("Kids Furniture", "Sleep & Bedding"),
    "Dreampod Swaddles":       ("Kids Furniture", "Sleep & Bedding"),
    "Blankets":                ("Kids Furniture", "Sleep & Bedding"),

    # Nursing & feeding
    "Bottle Feeding":          ("Nursing & Feeding", "Feeding Bottles"),
    "Breastfeeding":           ("Nursing & Feeding", "Breastfeeding"),
    "Pregnancy & Nursing Pillows": ("Nursing & Feeding", "Nursing Pillows"),
    "Baby Weaning":            ("Nursing & Feeding", "Weaning"),
    "Soothers":                ("Nursing & Feeding", "Soothers"),
    "Teethers":                ("Nursing & Feeding", "Teethers"),
    "Bibs & Muslins":          ("Nursing & Feeding", "Bibs"),
    "Sterilisers":             ("Nursing & Feeding", "Sterilisers"),
    "Cutlery":                 ("Nursing & Feeding", "Feeding Sets"),

    # Bathtime & changing
    "Baths":                   ("Bathtime & Changing", "Baby Baths"),
    "Bath Seats":              ("Bathtime & Changing", "Bath Accessories"),
    "Bath Support":            ("Bathtime & Changing", "Bath Accessories"),
    "Bath Toys":               ("Bathtime & Changing", "Bath Toys"),
    "Changing Mats":           ("Bathtime & Changing", "Changing Mats"),
    "Potties":                 ("Bathtime & Changing", "Potty Training"),
    "Nappy Bins":              ("Bathtime & Changing", "Nappy Bins"),

    # Bags & storage
    "Changing Bags":           ("Bags & Storage", "Changing Bags"),
    "Nappy Caddy":             ("Bags & Storage", None),
    "Childrens Bags":          ("Bags & Storage", None),
    "Storage":                 ("Bags & Storage", "Home Storage"),
    "Stroller Organiser":      ("Bags & Storage", "Stroller Organizers"),

    # Play & development
    "Activity Toys":           ("Play & Development", "Activity Toys"),
    "Books":                   ("Play & Development", "Book"),
    "Soft Toys":               ("Play & Development", "Toys"),
    "Eco Friendly & Wooden Toys": ("Play & Development", "Toys"),
    "Jigsaws & Puzzles":       ("Play & Development", "Toys"),
    "Mobiles":                 ("Play & Development", "Toys"),
    "Travel Toys":             ("Play & Development", "Toys"),
    "Rocking Animals":         ("Play & Development", "Toys"),
    "Toy Bars":                ("Play & Development", "Toys"),
    "Playmats & Gyms":         ("Play & Development", "Playmat"),
    "Rockers":                 ("Play & Development", "Rockers & Bouncers"),
    "Bouncers":                ("Play & Development", "Rockers & Bouncers"),
    "Swings":                  ("Play & Development", "Rockers & Bouncers"),
    "Baby Floor Seating":      ("Play & Development", "Rockers & Bouncers"),
    "Baby Seating":            ("Play & Development", "Rockers & Bouncers"),
    "Walker":                  ("Play & Development", "Baby Walkers"),
    "Walkers":                 ("Play & Development", "Baby Walkers"),
    "Outdoor Play":            ("Play & Development", "Outdoor Play"),
    "Tummy Time":              ("Play & Development", "Tummy Time"),
    "Comforters":              ("Play & Development", "Comforters"),

    # Outdoor & active
    "Safety Reins":            ("Outdoor & Active", "Safety Gear"),
}

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "purchase", "free delivery", "free shipping",
    "mamasandpapas.com", "mamas & papas",
]


def clean_html(html):
    """Strip tags but keep the structure the frontend's own formatter looks
    for (product-details.html's formatDescriptionHtml): bullet points as
    "\\n• ..." lines and paragraph breaks as blank lines — collapsing
    everything to one flat space-joined string loses list/paragraph
    structure the source HTML actually had."""
    if not html:
        return ""
    # Strip the trailing breadcrumb line ("Furniture > Baby & Toddler
    # Furniture > High Chairs & Boosters Seats", "Clothing & Accessories >
    # Clothing > Baby & Toddler Clothing > Baby & Toddler Outerwear" etc.)
    # Mamas & Papas appends to the end of body_html — it's site
    # navigation, not product copy. The separators arrive HTML-entity-
    # encoded ("&amp;", "&gt;"), not as literal "&"/">" — matching only
    # the literal form (as this used to) never matched anything, so the
    # breadcrumb silently survived into every description (found
    # 2026-10-13). Found again 2026-11-10 (user spotted "Furniture > Baby
    # & Toddler Furniture > High Chairs & Boosters Seats" leaking through
    # on a highchair): that version assumed "Baby & Toddler" is always
    # immediately followed by ">" and preceded by at most one simple
    # "word >" segment — neither held here (the category name repeats
    # right after "Toddler" before the next ">", and multi-level prefixes
    # like "Clothing & Accessories > Clothing >" have their own internal
    # "&amp;" that a plain \w-based word class doesn't match as part of
    # one token). Two passes instead of one regex: strip from the first
    # "Baby & Toddler" to the true end of the string (that phrase is
    # site-taxonomy wording, never legitimate product-description prose,
    # same assumption the 2026-10-13 fix already made), then repeatedly
    # peel off whatever "something >" breadcrumb segments are left
    # dangling at the very end — there can be more than one level, so
    # this loops until nothing more matches. Separator here must be the
    # entity form "&gt;" only, not a literal ">" — a literal ">" also
    # closes every real HTML tag (e.g. a dangling "</p><p>" left behind
    # right before "Baby & Toddler"), and matching that too made this
    # loop swallow real sentences along with the tag debris (caught
    # 2026-11-10 testing this fix: "Soft Velcro fastening for easy
    # adjustment.</p><p>" collapsed all the way to "").
    #
    # "Baby & Toddler" can also appear as ordinary lowercase prose mid-
    # description (e.g. "...comfortable feeds with baby & toddler" on a
    # nursing chair) — cutting from the first occurrence to the end of
    # the string regardless of what follows destroyed ~95% of that
    # description (caught backfilling live data 2026-11-10). Only cut
    # when everything from that point to the end actually looks like a
    # breadcrumb tail: short, and every token is either a separator or a
    # Title-Case word — real sentences always contain lowercase glue
    # words ("with", "for", "and"...) that this rejects.
    def _is_breadcrumb_tail(tail):
        tail = tail.strip()
        if not tail or len(tail) > 200:
            return False
        tokens = tail.replace("&gt;", " &gt; ").split()
        return bool(tokens) and all(
            tok in ("&gt;", "&amp;", "&", ">") or re.match(r"^[A-Z][A-Za-z]*$", tok)
            for tok in tokens
        )
    for m in re.finditer(r"Baby\s*(?:&amp;|&)\s*Toddler\b", html, flags=re.IGNORECASE):
        if _is_breadcrumb_tail(html[m.start():]):
            html = html[:m.start()]
            break
    while True:
        stripped = re.sub(r"(?:[^\s>]+\s+){0,5}[^\s>]*&gt;\s*$", "", html, flags=re.IGNORECASE)
        if stripped == html:
            break
        html = stripped

    def li_repl(m):
        inner = re.sub(r"<[^>]+>", " ", m.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        return f"\n• {inner}" if inner else ""
    html = re.sub(r"<li[^>]*>(.*?)</li>", li_repl, html, flags=re.IGNORECASE | re.DOTALL)

    html = re.sub(r"</p>", "\n\n", html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", html)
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


# Mamas & Papas' own product_type taxonomy tags a second-seat/converter-kit
# accessory the same generic "Pushchairs" as an actual complete pushchair
# (found 2026-09-25: "Cybex Gazelle S Second Seat Unit", "iCandy Orange 4
# Twin Converter Kit" — both attach-to-an-existing-frame add-ons, not a
# standalone comparable product, same issue fixed for Cybex UK's own site
# in scraper_cybex.py's is_component_part()). Checked the store's own tags
# too — no distinguishing signal there either, has to be name-based.
COMPONENT_NAME_RE = re.compile(
    r"\bsecond seat\b|\bextra seat\b|\badditional seat\b|\bseat unit\b"
    r"|\btwin kit\b|\bconverter kit\b|\bconversion kit\b",
    re.IGNORECASE,
)

# Same root cause, opposite fix: a standalone carrycot (buyable on its own,
# clips onto an existing pushchair frame) is a genuine, comparable product —
# it just needs the right subcategory, which product_type doesn't give it
# (also generic "Pushchairs"). Found 2026-09-25: 27 live listings like "Nuna
# Mixx Carrycot" / "Cybex Gazelle S Carrycot" sitting with no subcategory.
# Excludes: a *complete pushchair* that happens to include a carrycot
# ("...incl. Foldable Carry Cot", "Pushchair and Carrycot", "+ Carrycot" —
# priced like a pushchair, not an accessory) and a carrycot *fabric/cover*
# replacement part (not a usable carrycot on its own).
CARRYCOT_NAME_RE = re.compile(r"\bcarry\s*cot\b", re.IGNORECASE)
CARRYCOT_COMBO_RE = re.compile(
    r"pushchair|stroller|pram\b|travel system|\band\b|\bwith\b|\+|\bincl\b|\bincluding\b",
    re.IGNORECASE,
)
CARRYCOT_SPARE_RE = re.compile(r"\bfabric\b|\bcover\b|\bliner\b|\bstand\b|\bapron\b", re.IGNORECASE)

# "Bibs & Muslins" is one raw product_type covering two different things —
# without a title check every muslin square lands under subcategory "Bibs"
# (found 2026-10-14: 11 "Muslin Squares" listings sitting in the Bibs filter).
MUSLIN_NAME_RE = re.compile(r"\bmuslin", re.IGNORECASE)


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
#     "Age Suitability: Approx. 6 months - 3 years or 15kg" — found
# 2026-11-06 (user-forwarded review): the bare version above requires the
# number right after the colon, so "Approx." sitting in between made this
# miss entirely despite the age being stated in plain English; the
# optional qualifier here covers that without changing the bare case.
AGE_SUITABILITY_MONTHS_RE = re.compile(r'age\s*suitability:?\s*(?:approx\.?\s*)?(\d{1,2})\s*months?', re.IGNORECASE)
# Same spec row, but the unit only appears once at the end of the range
# ("Age Suitability: approx. 3 - 6 months", "...0 - 1 months") rather than
# after each number — the pattern above needs "months" right after the
# first digit, so this phrasing needs its own regex. Checked separately
# below since AGE_SUITABILITY_MONTHS_RE already covers the "6 months - 3
# years" shape (unit right after the first number) correctly on its own.
AGE_SUITABILITY_RANGE_MONTHS_RE = re.compile(r'age\s*suitability:?\s*(?:approx\.?\s*)?(\d{1,2})\s*-\s*\d{1,3}\s*months?', re.IGNORECASE)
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
        (AGE_SUITABILITY_MONTHS_RE, 1), (AGE_SUITABILITY_RANGE_MONTHS_RE, 1),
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


# The PRODUCT's own weight (a pushchair chassis, mainly) — never a child
# weight limit. Narrow on purpose: only matches phrasing unambiguously
# about the product itself ("Weighing just 6.5kg", "Product Weight: 7.5kg"),
# or a bare "Weight: Xkg" spec line not preceded by "suitability"/"max"/
# "child" (those are the CHILD's weight limit, e.g. "Weight Suitability:
# 22kg", and must never be read as the product's own weight). Ported from
# the same patterns validated against live catalogue data on the website
# (see product-details.html's normalizeSpecs), 2026-11-03.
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
# display string, same reasoning/pattern as extract_weight_kg above. The
# "cm" suffix is mandatory on whichever number comes last (3-number tried
# first, then falls back to 2-number) rather than optional throughout — an
# earlier version with "cm" fully optional on a 2-number match mistook a
# Baby Monitor's screen resolution ("1024x600") for a size in cm.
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
    if category in ("Pushchairs", "Car Seats") and COMPONENT_NAME_RE.search(title):
        return None

    if category == "Pushchairs" and not subcategory and CARRYCOT_NAME_RE.search(title):
        if CARRYCOT_SPARE_RE.search(title):
            return None
        if not CARRYCOT_COMBO_RE.search(title):
            subcategory = "Carrycots"

    if subcategory == "Bibs" and MUSLIN_NAME_RE.search(title):
        subcategory = "Muslin Squares"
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
    age_min_months = extract_age_min_months(f"{title} {description}")
    weight_kg = extract_weight_kg(f"{title} {description}")
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")

    return {
        "external_id":    f"mamasandpapas-{handle}",
        "name":           title[:250],
        "brand":          vendor[:100],
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "product_url":    f"{STORE_URL}/products/{handle}",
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
        "seat_group":     seat_group,
        "is_isofix":      is_isofix,
        "is_isize":       is_isize,
        "is_from_birth":    is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "weight_kg":      weight_kg,
        "dimensions_cm": dimensions_cm,
        "material":       material,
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
    print("Парсим Mamas & Papas")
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
