"""JoyBuy UK — imported from its Awin product datafeed (fid 114093), not
scraped off joybuy.co.uk directly.

joybuy.co.uk runs a JD.com-style bot-risk wall: a plain unauthenticated
request to ANY path (homepage, /s search, /dp/<id> product pages) gets a
307 redirect straight to a risk/CAPTCHA challenge (`/user/risk/pic?...
risk_handler...`) before any real content comes back — confirmed via raw
curl, headers included, 2026-10-29. Unlike the other Awin-feed scrapers
in this project (scraper_starlightbeds.py, scraper_readysteadybed.py),
there is deliberately NO live-fetch enrichment step here — any such
request would just hit the same wall. Everything comes from the feed as-is.

The feed is JoyBuy's entire general-merchandise catalogue (~30,800 rows —
groceries, electronics, fashion, pet supplies, etc.), so this only keeps
rows whose merchant_category starts with "Baby & Toddler" (627 rows as of
2026-10-29). Within that slice, the merchant's own 3rd-level category tag
is frequently wrong (an RC stunt car filed under "Rattles", shower gel
under "Shower Visors", hair/body wash under "Baby Wipe Dispensers &
Warmers", nappies under "Swaddling Blankets", toy cars/phones under "Baby
& Toddler Car Seat Accessories" alongside genuinely real car seats, real
pushchairs/strollers/travel cots mixed into "Baby Stroller Accessories"
alongside real accessories) — classify() below mostly ignores the 3rd-level
tag and derives category/subcategory from the product name instead,
falling back to the (more reliable) 2nd-level tag only when no name
pattern matches.

AWIN_API_KEY must be set (same publisher-level download token as every
other Awin-sourced store in this project) — without it this scraper does
nothing.
"""

from datetime import datetime, timezone
import csv
import gzip
import io
import os
import re
import requests
import psycopg2
import psycopg2.extras

DB_URL = os.environ.get("DB_URL", "")
AWIN_API_KEY = os.environ.get("AWIN_API_KEY", "")

SOURCE_STORE = "JoyBuy UK"
BRAND_DEFAULT = "JoyBuy"
FEED_ID = "114093"

FEED_COLUMNS = (
    "aw_deep_link,product_name,aw_product_id,merchant_product_id,merchant_image_url,"
    "description,merchant_category,search_price,merchant_name,merchant_id,category_name,"
    "category_id,aw_image_url,currency,store_price,delivery_cost,merchant_deep_link,"
    "language,last_updated,display_price,data_feed_id,brand_name,brand_id,colour,"
    "product_short_description,specifications,condition,product_model,model_number,"
    "dimensions,keywords,promotional_text,product_type,commission_group,"
    "merchant_product_category_path,merchant_product_second_category,"
    "merchant_product_third_category,rrp_price,saving,savings_percent,base_price,"
    "base_price_amount,base_price_text,product_price_old,delivery_restrictions,"
    "delivery_weight,warranty,terms_of_contract,delivery_time,in_stock,merchant_thumb_url,"
    "large_image,alternate_image,aw_thumb_url,alternate_image_two,alternate_image_three,"
    "alternate_image_four,reviews,average_rating,rating,number_available"
)
FEED_URL = (
    f"https://productdata.awin.com/datafeed/download/apikey/{AWIN_API_KEY}/"
    f"language/en/fid/{FEED_ID}/rid/0/hasEnhancedFeeds/0/columns/{FEED_COLUMNS}/"
    f"format/csv/delimiter/%7C/compression/gzip/adultcontent/1/"
)

# Clearly out-of-scope general-toy items that happened to be filed under
# "Baby & Toddler" by the merchant (an RC car, archery sets) — same spirit
# as scraper_elodiedetails.py excluding candles/soothers.
EXCLUDE_KEYWORDS = ("rc stunt", "archery", "bow and arrow")

TOY_SUBCAT_MAP = {
    "Rattles": "Toys",
    "Play Mats & Gyms": "Playmat",
    "Push & Pull Toys": "Toys",
    "Baby Soothers": "Comforters",  # feed's own mislabel — actual items are muslin comforters/plush
    "Baby Activity Toys": "Activity Toys",
    "Alphabet Toys": "Toys",
    "Baby Walkers & Entertainers": "Toys",
}

NURSING_SUBCAT_MAP = {
    "Baby Bottles": "Bottles",
    "Baby & Toddler Food": "Baby Food",
    "Nursing Pillows": "Nursing Pillows",
    "Nursing Pillow Covers": "Nursing Pillows",
    "Nursing Covers": "Nursing Covers",
    "Sippy Cups": "Sippy Cups",
    "Bottle Warmers & Sterilizers": "Sterilisers",
    "Breast Pumps": "Breast Pumps",
    "Breast Pump Accessories": "Breast Pumps",
    "Baby Bottle Nipples & Liners": "Bottles",
    "Bibs": "Bibs",
}

BATHING_SUBCAT_MAP = {
    "Pacifier Wipes": "Wipes",
    "Pacifiers & Teethers": "Dummies & Teethers",
    "Baby Health & Grooming Kits": "Skincare",
    "Nasal Aspirators": "Health",
    "Shower Visors": "Bath & Shower",  # feed's own mislabel — actual items are bubble bath/shower gel
    "Baby Bathtubs & Bath Seats": "Bath Seats",
    "Baby Wipe Dispensers & Warmers": "Skincare",  # feed's own mislabel — actual items are hair/body wash
    "Changing Mat & Tray Covers": "Changing Mats",
}

# Deliberately narrow — "cup holder"/"rain cover"/"footmuff" are common
# *included-features* phrases in a real pushchair's own keyword-stuffed
# title (e.g. "...Stroller..., Rain Cover, Footmuff, Storage Bag, Cup
# Holder"), not reliable accessory-only signals; "organizer"/"fan" are.
PUSHCHAIR_ACCESSORY_RE = re.compile(r"organi[sz]er|\bfan\b", re.I)
REAL_PUSHCHAIR_RE = re.compile(r"\bpushchair\b|\bstroller\b|\bbuggy\b", re.I)
REAL_CARSEAT_RE = re.compile(r"isofix|booster|group\s*\d|r129", re.I)
CARSEAT_ACCESSORY_RE = re.compile(r"car seat.*(protector|cover)", re.I)
TRAVEL_COT_RE = re.compile(r"travel cot", re.I)
CARRIER_RE = re.compile(r"\bcarrier\b|\bsling\b|baby wrap", re.I)
RIDE_ON_RE = re.compile(r"ride.?on", re.I)
# A ride-on suitcase/trolley is functionally kids' luggage with a ride-on
# gimmick, not a toy — found 2026-11-15 (Jovikids JOYRIDE), user asked for
# its own category rather than lumping it into "Play & Development/Toys"
# with generic ride-on cars/trikes. Checked before this one lands: no
# other product anywhere in the live catalogue matches "suitcase"/
# "trolley", so this is new ground, not a reclassification of an existing
# bucket.
RIDE_ON_LUGGAGE_RE = re.compile(r"\bsuitcase\b|\btrolley\b", re.I)
NAPPY_RE = re.compile(r"nappies|nappy|diaper", re.I)
# Found 2026-10-29: 46 of the 352 "Nursing & Feeding" rows are actually
# dummies/pacifiers (mostly BIBS/MAM/Tommee Tippee) filed under "Baby
# Bottles" (39), "Nursing Pillows" (5), or "Sippy Cups" (2) — the
# merchant's 3rd-level tag is unreliable here same as everywhere else in
# this feed. "Soothers" matches the subcategory label already used by
# scraper_mamasandpapas.py/scraper_naturalbabyshower.py for the same
# category of product. Teethers folded into the same bucket (common
# real-world pairing, "Dummies & Teethers").
SOOTHER_RE = re.compile(r"\bsoothers?\b|\bdumm(y|ies)\b|\bpacifier|\bteethers?\b", re.I)
SWADDLE_RE = re.compile(r"\bswaddle[sd]?\b", re.I)
STERILISER_RE = re.compile(r"sterili[sz]er", re.I)

# Age (months) — same regex block as scraper_mamasandpapas.py and the
# other 12 scrapers this was wired into for Car Seats/High Chairs
# coverage (see project memory). Applied here across every category, not
# gated to Car Seats — JoyBuy's own product names routinely bake the age
# straight into the title in exactly the "X+Months" shape this already
# matches (e.g. "BIBS Soother Clip Loop 0+Months"), so restricting this
# to Car Seats would throw away free, already-covered signal elsewhere
# in the catalogue.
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
AGE_AGED_YEARS_RE = re.compile(r'\baged\s+(\d{1,2})\s*years?\b', re.IGNORECASE)
# "suitable for children aged 3 and up" — found 2026-11-15 (a Jovikids
# ride-on suitcase listing): no bare "years"/"months" unit at all, just
# "and up" after the number. Audited the full live catalogue first — this
# exact phrasing matched only this one product, not a systemic gap, so
# this clause is added here only, not propagated to every scraper file
# that shares this regex family unless a second real case turns up.
AGE_AGED_AND_UP_RE = re.compile(r'\baged\s+(\d{1,2})\s+and\s+up\b', re.IGNORECASE)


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
        (AGE_AGED_AND_UP_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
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


def classify(name, group, subgroup):
    n = name.lower()

    if "monitor" in n or subgroup == "Baby Monitors":
        return "Baby Monitors", None

    # Scoped to this one 2nd-level group deliberately: its own 3rd-level
    # tags mix real pushchairs/car seats/travel cots in with genuine
    # accessories and mislabeled toys, so name-based overrides are needed
    # here — but applying the same regexes catalogue-wide produces false
    # positives from unrelated items whose keyword-stuffed titles merely
    # mention compatibility (e.g. a baby blanket described as "suitable
    # for Stroller" matches \bstroller\b despite not being one).
    if group == "Baby Transport Accessories":
        if REAL_PUSHCHAIR_RE.search(n) and not PUSHCHAIR_ACCESSORY_RE.search(n):
            return "Pushchairs", None
        if PUSHCHAIR_ACCESSORY_RE.search(n):
            return "Pushchairs", "Accessories"

        if REAL_CARSEAT_RE.search(n):
            return "Car Seats", None
        if CARSEAT_ACCESSORY_RE.search(n):
            return "Car Seats", "Accessories"

        if TRAVEL_COT_RE.search(n):
            return "Travel Cots", None

        if CARRIER_RE.search(n):
            return "Baby Carriers", None

        if RIDE_ON_RE.search(n):
            if RIDE_ON_LUGGAGE_RE.search(n):
                return "Bags & Storage", "Kids Luggage"
            return "Play & Development", "Toys"

        # Toy vehicles/phones (Peppa Pig car, Fisher-Price phone, etc.)
        # filed under the same 3rd-level tag as real car seats, with none
        # of the real-car-seat signals above having matched.
        if subgroup == "Baby & Toddler Car Seat Accessories":
            return "Play & Development", "Toys"

    if group == "Baby Toys & Activity Equipment":
        return "Play & Development", TOY_SUBCAT_MAP.get(subgroup, "Toys")

    if group == "Nursing & Feeding":
        if NAPPY_RE.search(n):
            return "Bathtime & Changing", "Nappies"
        if SOOTHER_RE.search(n):
            return "Nursing & Feeding", "Soothers"
        if SWADDLE_RE.search(n):
            return "Nursing & Feeding", "Swaddling"
        if STERILISER_RE.search(n):
            return "Nursing & Feeding", "Sterilisers"
        return "Nursing & Feeding", NURSING_SUBCAT_MAP.get(subgroup, subgroup or None)

    if group == "Swaddling & Receiving Blankets":
        if NAPPY_RE.search(n):
            return "Bathtime & Changing", "Nappies"
        return "Nursing & Feeding", "Swaddling"

    if group in ("Baby Health", "Baby Bathing", "Diapering"):
        return "Bathtime & Changing", BATHING_SUBCAT_MAP.get(subgroup, subgroup or None)

    if group == "Baby Transport Accessories":
        return "Baby Carriers", None

    if group == "Baby Safety":
        return "Clothing & Gear", "Safety"

    return "Clothing & Gear", None


def fix_text(s):
    if not s:
        return s
    # JD/joybuy's own feed leaks fullwidth CJK punctuation into otherwise
    # plain English text (found 2026-10-29, e.g. "34 Soothing Sounds， 7
    # -Colour Night Light") — normalize to standard ASCII equivalents.
    s = s.replace("，", ", ").replace("＜", "<").replace("＞", ">")
    return re.sub(r"\s+", " ", s).strip()


def fetch_feed():
    if not AWIN_API_KEY:
        print("AWIN_API_KEY не задан — пропускаем.")
        return []
    r = requests.get(FEED_URL, timeout=120)
    r.raise_for_status()
    raw = gzip.decompress(r.content)
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    return list(reader)


def process_row(row):
    merchant_cat = row.get("merchant_category", "") or ""
    if not merchant_cat.startswith("Baby & Toddler"):
        return None

    parts = [p.strip() for p in merchant_cat.split(">")]
    group = parts[1] if len(parts) > 1 else ""
    subgroup = parts[2] if len(parts) > 2 else ""

    name = fix_text(row.get("product_name", ""))
    if not name:
        return None
    name_l = name.lower()
    if any(kw in name_l for kw in EXCLUDE_KEYWORDS):
        return None

    price_raw = (row.get("search_price") or "").strip()
    if not price_raw:
        return None

    category, subcategory = classify(name, group, subgroup)

    in_stock_raw = (row.get("in_stock") or "").strip().lower()
    availability = "in_stock" if in_stock_raw in ("1", "true", "yes") else "out_of_stock"

    image_url = row.get("merchant_image_url") or ""
    # Found 2026-11-09 (user noticed hover-swap never working on this
    # store's cards): the feed is already downloaded with alternate_image/
    # alternate_image_two/_three/_four columns (see FEED_COLUMNS above) —
    # they were just never read. large_image/aw_image_url are typically
    # just a bigger copy of the same primary photo on Awin feeds, not a
    # genuinely different angle, so they're deliberately not used here.
    alt_images = [row.get(c) for c in ("alternate_image", "alternate_image_two", "alternate_image_three", "alternate_image_four")]
    image_hover_url = next((u for u in alt_images if u and u != image_url), None)
    description = fix_text(row.get("description", ""))[:2000]
    age_min_months = extract_age_min_months(f"{name} {description}")
    dimensions_cm = extract_dimensions_cm(f"{name} {description}")
    material = extract_material(f"{name} {description}")

    # rrp_price was already being pulled from the feed (see FEED_COLUMNS
    # above) but never actually read — every row hardcoded discount_type
    # to "none" and price_original to None regardless of what the feed
    # said (found 2026-11-16, user-reported: JoyBuy's own Ayla pushchair
    # page shows a £358.80 was-price next to £159.00, with nothing shown
    # on this site). Same "rrp > current price = a real markdown" rule
    # scraper_pramworld.py already uses for its own `rrp` field.
    price_val = float(price_raw)
    rrp_raw = (row.get("rrp_price") or "").strip()
    price_original = None
    discount_type = "none"
    if rrp_raw:
        try:
            rrp_val = float(rrp_raw)
            if rrp_val > price_val:
                price_original = f"£{rrp_val:.2f}"
                discount_type = "sale"
        except ValueError:
            pass

    return {
        "external_id": f"joybuy-{row['merchant_product_id']}",
        "name": name[:250],
        "brand": fix_text(row.get("brand_name", "")) or BRAND_DEFAULT,
        "source_store": SOURCE_STORE,
        "image_url": image_url,
        "images": [u for u in [image_url] + alt_images if u],
        "image_hover_url": image_hover_url,
        "product_url": row.get("merchant_deep_link") or "",
        "category_url": "https://www.joybuy.co.uk",
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": category,
        "subcategory": subcategory,
        "discount_type": discount_type,
        "price_current": f"£{price_val:.2f}",
        "price_original": price_original,
        "currency": row.get("currency") or "GBP",
        "availability": availability,
        "in_stock": availability == "in_stock",
        "description": description,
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
                availability, in_stock, description, age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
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
    print("Импортируем JoyBuy UK (Awin datafeed)")
    print("=" * 50)

    rows = fetch_feed()
    print(f"Всего строк в фиде: {len(rows)}")

    products = [process_row(r) for r in rows]
    products = [p for p in products if p]
    print(f"После фильтра Baby & Toddler и классификации: {len(products)}")

    by_cat = {}
    for p in products:
        by_cat.setdefault(p["category"], 0)
        by_cat[p["category"]] += 1
    for cat, cnt in sorted(by_cat.items()):
        print(f"  {cat}: {cnt}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
