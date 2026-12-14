"""Amazon Sellers Programme (UK) — imported from its Awin PartnerBoost
product datafeed, not scraped. Same "feed access doesn't require program
approval" approach as scraper_starlightbeds.py/scraper_readysteadybed.py.

Deliberately narrow scope — this feed's own "Baby Products" category
(~99 real listings, deduped) is mostly spare parts/accessories for one
brand's electric breast pump line (flanges, valves, sizing inserts,
dust covers — nothing another store sells, so nothing to price-compare)
and generic home-security IP cameras marketing-tagged "baby monitor"
despite having no nursery-specific features. Neither adds real
price-comparison value, so only three in-scope product types are kept:
Pushchairs, Car Seats, and standalone breast pump units (brand_name
decided 2026-11-11 after a user-forwarded review of the full category).

The brand overlap is deliberate, not a mistake: most Car Seats/Pushchairs
rows here are the exact same Jovikids Ayla/Ranger/Rober+/Leon models this
site already carries via JoyBuy UK — adding Amazon as a second listing is
the whole point, feeding match_products.py's existing cross-store price
comparison rather than growing the catalogue's product count.

Known limitation, accepted deliberately (2026-11-11 decision): this
feed's search_price is "price provided by the brand at the last
feed update" per Awin's own PartnerBoost guidelines — not a live Buy Box
price. Unlike Starlight Beds/Ready Steady Bed (both Shopify stores, so
their own products.json can be re-fetched for a live price), Amazon has
no equivalent per-listing JSON endpoint a scraper can hit, so there is no
"enrich with live price" step here — the feed price is used as-is. This
is the same risk that got Amazon Sellers Programme pulled once before;
re-added anyway because every duplicate listing here feeds price
comparison on an already-carried product, which is judged worth the
staleness risk given the alternative is just one price point instead of
two.

AWIN_API_KEY must be set (same publisher-level download token as every
Awin-sourced store) — without it this scraper does nothing.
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

SOURCE_STORE = "Amazon Sellers Programme (UK)"

# fid 110672 is a strict superset of 110739 for this merchant's Baby
# Products rows (checked 2026-11-11: 110739 contributed zero ids not
# already in 110672) — using just the one avoids the ~90% duplicate-row
# problem requesting both at once produces, with no coverage loss.
FEED_COLUMNS = (
    "merchant_product_id,aw_product_id,product_name,merchant_image_url,"
    "description,merchant_category,search_price,currency,merchant_deep_link,"
    "brand_name,in_stock,data_feed_id"
)
FEED_URL = (
    f"https://productdata.awin.com/datafeed/download/apikey/{AWIN_API_KEY}/"
    f"language/en/fid/110672/rid/0/hasEnhancedFeeds/0/columns/{FEED_COLUMNS}/"
    f"format/csv/delimiter/%7C/compression/gzip/adultcontent/1/"
)

# Deliberately NOT matching on the feed's own merchant_category
# ("Baby Products") — that field is the brand's own broad self-tagging
# (confirmed 2026-11-11 it also tags generic security cameras this way)
# and isn't reliable enough on its own; name-based matching is the same
# "trust what the product actually says, not a loose category label"
# approach used throughout this repo's other category-mapping logic.
PUSHCHAIR_RE = re.compile(r'\b(strollers?|pushchairs?|prams?|buggy|buggies|travel system)\b', re.IGNORECASE)
CARSEAT_RE = re.compile(r'\bcar seats?\b|\bbooster seats?\b', re.IGNORECASE)
# A standalone pump unit's own name always starts with the brand+"breast
# pump" phrase ("eufy Breast Pump S1, Wearable..."); every spare-part/
# accessory row instead starts with "eufy Original ..." or "eufy Security
# Wearable Breast Pump <part name>" — checked 2026-11-11 against the full
# live feed before relying on this to distinguish a sellable unit from a
# compatible replacement part.
PUMP_UNIT_RE = re.compile(r'^(eufy breast pump|mommed double breast pumps?|ncvi (double electric|hands free) breast pump)\b', re.IGNORECASE)
# Catches what the three regexes above would otherwise false-positive on:
# "Pram Fan" (a clip-on accessory, matches \bprams?\b), "Car Seatbelt..."
# pads (not actually a seat), and "eufy Breast Pump E20/S1/S1 Pro/S1 Pro
# Flex, 24mm Double-Sealed Flange" (a universal spare flange, not a unit
# — slips past PUMP_UNIT_RE's own prefix match since its name also
# happens to start with "eufy Breast Pump").
NON_PRODUCT_RE = re.compile(
    r'\b(fan|seatbelt|shoulder pad|organiser|organizer|cover|liner|clip|'
    r'flange|valve|diaphragm|duckbill|sizing insert)\b',
    re.IGNORECASE,
)

# Same patterns scraper_nurserystore.py carries its own copy of — added
# 2026-11-11 after the first pass of this scraper only extracted the
# ISOFIX/i-Size/age fields, missing weight/dimensions/material/cabin-
# approved that other stores' Pushchairs/Car Seats rows commonly have
# (34%/40%/42% of Pushchairs catalogue-wide respectively) — a user asked
# directly why these weren't filled in from the start rather than found
# one report at a time.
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


WEIGHT_WEIGHS_RE = re.compile(r'\bweigh(?:s|ing)?\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_LIGHT_AT_RE = re.compile(r'\b(?:ultra-?light|lightweight)\s+at\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_RE = re.compile(r'\bweight\s*:\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_EXCLUDE_RE = re.compile(r'(suitab|\bmax|\bchild)', re.IGNORECASE)


def extract_weight_kg(text):
    if not text:
        return None
    for rx in (WEIGHT_WEIGHS_RE, WEIGHT_LIGHT_AT_RE):
        m = rx.search(text)
        if m:
            return float(m.group(1))
    m = WEIGHT_BARE_RE.search(text)
    if m:
        before = text[max(0, m.start() - 25):m.start()]
        if not WEIGHT_BARE_EXCLUDE_RE.search(before):
            return float(m.group(1))
    return None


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


# Cabin-approved is an orthogonal Pushchairs feature flag, not a distinct
# form factor — same convention scraper_nurserystore.py uses.
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(
    r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b',
    re.IGNORECASE
)

CAR_SEAT_GROUP_RE = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
CAR_SEAT_ISIZE_RE = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
CAR_SEAT_ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)

# product-details.html's own extractColourFromName() only looks for a
# trailing " - Colour" (dash) pattern — this feed's own naming convention
# puts the colour as the LAST comma-separated segment instead ("...Thick
# Cushion, Milkstone"), which that shared function never matches, so no
# product here ever got a colour shown (found 2026-11-11, user-reported).
# Scoped to this scraper rather than touching the shared JS function,
# which other stores' exact dash-based behaviour already depends on.
AMAZON_PACK_COUNT_RE = re.compile(r'^\d+\s*(pcs?|pack|x)$', re.IGNORECASE)
# Known non-colour trailing descriptors actually observed in this feed's
# own vocabulary — same "deny what's definitely not a colour" approach as
# product-details.html's own COLOUR_DENY_RE, just tuned to what this
# specific feed's titles repeat.
AMAZON_NON_COLOUR_RE = re.compile(
    r'^(isofix|highback|shock-absorbing|adjustable recline|one-hand fold|'
    r'thick cushion|rechargeable|leak-proof design|hands free|'
    r'with support leg|wearable|in)$',
    re.IGNORECASE,
)
# Used only to validate the "last word of an over-long segment" fallback
# below — accepting ANY short trailing word there risked false positives
# (found 2026-11-11: "...with Heating Technology" wrongly yielded
# "Technology" as a colour before this check was added).
AMAZON_KNOWN_COLOUR_WORDS = {
    'black', 'white', 'grey', 'gray', 'charcoal', 'graphite', 'ivory', 'cream',
    'beige', 'tan', 'brown', 'navy', 'blue', 'teal', 'green', 'olive', 'khaki',
    'pink', 'rose', 'red', 'burgundy', 'orange', 'yellow', 'gold', 'purple',
    'lilac', 'lavender', 'mint', 'sand', 'stone', 'natural',
}


def extract_colour_from_name(name):
    segments = [s.strip() for s in name.split(",") if s.strip()]
    while segments and AMAZON_PACK_COUNT_RE.match(segments[-1]):
        segments.pop()
    if not segments:
        return None
    last = segments[-1]
    if AMAZON_NON_COLOUR_RE.match(last) or any(ch.isdigit() for ch in last):
        return None
    words = last.split()
    if len(words) > 2 or len(last) > 20:
        last_word = words[-1]
        return last_word if last_word.lower() in AMAZON_KNOWN_COLOUR_WORDS else None
    return last

# Same shape of patterns every other scraper in this repo carries its own
# copy of (e.g. scraper_babytrend.py) — kept here rather than imported
# since this repo's convention is one self-contained file per store. The
# parenthetical-range pattern allows an optional "approx." prefix inside
# the parens — found 2026-11-11 testing against a real borrowed
# description ("Designed for children from 100-150 cm (approx. 3-12
# years)"): the plain "(3-12 years)" shape these patterns elsewhere assume
# doesn't match when "approx." sits between the paren and the first digit.
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PAREN_MONTHS_RANGE_RE = re.compile(r'\((?:approx\.?\s*)?(\d{1,2})\s*months?\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RANGE_RE = re.compile(r'\((?:approx\.?\s*)?(\d{1,2})\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_AGED_YEARS_RANGE_RE = re.compile(r'\bage(?:d|s)?\s+(\d{1,2})\s*(?:-|to)\s*\d{1,2}\s*years?\b', re.IGNORECASE)
AGE_BIRTH_RE = re.compile(r'\bfrom\s+birth\b|\bnewborn\b', re.IGNORECASE)


def extract_age_min_months(text):
    if not text:
        return None
    t = text.lower()
    if AGE_BIRTH_RE.search(t):
        return 0
    for rx, mult in (
        (AGE_FROM_MONTHS_RE, 1), (AGE_PAREN_MONTHS_RANGE_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PAREN_YEARS_RANGE_RE, 12),
        (AGE_AGED_YEARS_RANGE_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
    return None


# This feed's brand_name is the Amazon seller account's display name, not
# a clean brand — "Jovikids UK", "NCVI-UK", "UK-eufy Security", "MomMed
# UK" (found 2026-11-11 checking real rows). Left as-is this would show
# "Jovikids UK" on brand.html and, more importantly, never match
# match_products.py's brand == "Jovikids" check (its own Jovikids
# cross-store matching exception, added the same day this scraper was),
# silently defeating the whole reason this store carries Jovikids
# listings. Strips one leading/trailing "UK" token (with its separator)
# — checked against every brand actually in this feed's in-scope rows.
BRAND_CLEANUP_RE = re.compile(r'^uk[-\s]+|[-\s]+uk$', re.IGNORECASE)


def clean_brand(raw):
    return BRAND_CLEANUP_RE.sub("", (raw or "").strip()).strip() or None


def classify(name):
    if NON_PRODUCT_RE.search(name):
        return None, None
    if PUSHCHAIR_RE.search(name):
        return "Pushchairs", None
    if CARSEAT_RE.search(name):
        return "Car Seats", None
    if PUMP_UNIT_RE.search(name):
        return "Nursing & Feeding", "Breastfeeding"
    return None, None


def fetch_feed():
    if not AWIN_API_KEY:
        print("AWIN_API_KEY не задан — пропускаем.")
        return []
    r = requests.get(FEED_URL, timeout=60)
    r.raise_for_status()
    raw = gzip.decompress(r.content)
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    return list(reader)


def fix_text(s):
    if not s:
        return s
    # Same mojibake class seen in scraper_starlightbeds.py, this feed's
    # own flavour of it ("360Â° Rotating", "Soft Coverâ") — found
    # 2026-11-11 checking real rows.
    s = s.replace("Â°", "°").replace("â€™", "’").replace("â€“", "–")
    s = s.replace("Â", "").replace("â", "")
    return re.sub(r"\s+", " ", s).strip()


# Fallback for when the feed gives no real description at all (its own
# `description` column is just the product name repeated verbatim —
# found 2026-11-11, user-reported "almost empty descriptions"). Only
# built from facts this scraper itself already extracted below (ISOFIX,
# i-Size, seat group, travel-system/one-hand-fold), never invented
# marketing copy — deliberately plain, matching the site's own "state
# what's actually known, nothing more" rule used elsewhere (e.g. the Eco
# & Safety section's "brand_claim" status). A product_group_key match
# (see match_products.py's propagate_real_descriptions) still takes
# priority whenever one exists — this only fires when there's nothing
# else to borrow.
def build_fallback_description(brand, category, subcategory, is_isofix, is_isize, seat_group, is_travel_system, is_one_hand_fold):
    if category == "Car Seats":
        parts = [f"{brand} car seat."]
        if is_isofix:
            parts.append("Fits using ISOFIX.")
        if is_isize:
            parts.append("i-Size (ECE R129) certified.")
        if seat_group:
            parts.append(f"{seat_group}.")
        return " ".join(parts)
    if category == "Pushchairs":
        parts = [f"{brand} pushchair."]
        if is_travel_system:
            parts.append("Compatible as part of a travel system.")
        if is_one_hand_fold:
            parts.append("One-hand fold.")
        return " ".join(parts)
    if category == "Nursing & Feeding" and subcategory == "Breastfeeding":
        return f"Electric breast pump from {brand}."
    return None


def process_row(row):
    # The merchant_category gate below turned out necessary, not just
    # belt-and-braces — found 2026-11-11 running the name-only classifier
    # against the WHOLE feed (not just this merchant's own "Baby Products"
    # rows): it pulled in PawHut dog strollers ("Pet Supplies") and a
    # FLEXISPOT office-chair lumbar cushion mentioning "Car Seat" in its
    # description ("Home & Kitchen"). merchant_category is reliable enough
    # as a top-level yes/no gate (every false positive found came from
    # OUTSIDE "Baby Products" entirely) even though it's too coarse to
    # trust for sub-categorizing WITHIN baby products, which is why the
    # name-based classify() below still does that part.
    if (row.get("merchant_category") or "").strip() != "Baby Products":
        return None

    name = fix_text(row.get("product_name", ""))
    if not name:
        return None
    category, subcategory = classify(name)
    if category is None:
        return None

    price_raw = (row.get("search_price") or "").strip()
    if not price_raw:
        return None

    in_stock_raw = (row.get("in_stock") or "").strip().lower()
    availability = "in_stock" if in_stock_raw in ("yes", "true", "1", "in stock") else "out_of_stock"

    brand = clean_brand(fix_text(row.get("brand_name", ""))) or SOURCE_STORE
    description = fix_text(row.get("description", ""))[:2000]
    text = f"{name} {description}"
    is_isofix = category == "Car Seats" and bool(CAR_SEAT_ISOFIX_RE.search(text))
    is_isize = category == "Car Seats" and bool(CAR_SEAT_ISIZE_RE.search(text))
    group_match = CAR_SEAT_GROUP_RE.search(text) if category == "Car Seats" else None
    seat_group = f"Group {group_match.group(1)}" if group_match else None

    is_travel_system = None
    is_one_hand_fold = None
    is_cabin_approved = None
    if category == "Pushchairs":
        is_one_hand_fold = bool(re.search(r'one[- ]hand(?:ed)?\s+fold', text, re.IGNORECASE))
        is_travel_system = bool(re.search(r'travel system', text, re.IGNORECASE))
        is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None

    age_min_months = extract_age_min_months(text) if category in ("Car Seats", "Pushchairs") else None
    colour = extract_colour_from_name(name)
    dimensions_cm = extract_dimensions_cm(text)
    material = extract_material(text)
    weight_kg = extract_weight_kg(text) if category == "Pushchairs" else None

    if not description or description.strip().lower() == name.strip().lower():
        description = build_fallback_description(
            brand, category, subcategory, is_isofix, is_isize, seat_group,
            is_travel_system, is_one_hand_fold,
        ) or description

    return {
        "external_id": f"amazonsellers-{row['merchant_product_id']}",
        "name": name[:250],
        "subtitle": colour,
        "brand": brand,
        "source_store": SOURCE_STORE,
        "image_url": row.get("merchant_image_url") or "",
        "images": [row["merchant_image_url"]] if row.get("merchant_image_url") else [],
        "image_hover_url": None,
        "product_url": row.get("merchant_deep_link") or "",
        "category_url": "https://www.amazon.co.uk",
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": category,
        "subcategory": subcategory,
        "discount_type": "none",
        "price_current": f"£{float(price_raw):.2f}",
        "price_original": None,
        "currency": row.get("currency") or "GBP",
        "availability": availability,
        "in_stock": availability == "in_stock",
        "description": description,
        "is_isofix": is_isofix if category == "Car Seats" else None,
        "is_isize": is_isize if category == "Car Seats" else None,
        "seat_group": seat_group,
        "is_travel_system": is_travel_system,
        "is_one_hand_fold": is_one_hand_fold,
        "is_cabin_approved": is_cabin_approved,
        "age_min_months": age_min_months,
        "dimensions_cm": dimensions_cm,
        "material": material,
        "weight_kg": weight_kg,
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
                external_id, name, subtitle, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description,
                is_isofix, is_isize, seat_group, is_travel_system, is_one_hand_fold, is_cabin_approved,
                age_min_months, dimensions_cm, material, weight_kg,
                updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(subtitle)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s,
                %(is_isofix)s, %(is_isize)s, %(seat_group)s, %(is_travel_system)s, %(is_one_hand_fold)s, %(is_cabin_approved)s,
                %(age_min_months)s, %(dimensions_cm)s, %(material)s, %(weight_kg)s,
                NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name              = EXCLUDED.name,
                subtitle          = COALESCE(EXCLUDED.subtitle, products.subtitle),
                brand             = EXCLUDED.brand,
                source_store      = EXCLUDED.source_store,
                image_url         = EXCLUDED.image_url,
                images            = EXCLUDED.images,
                image_hover_url   = EXCLUDED.image_hover_url,
                product_url       = EXCLUDED.product_url,
                category_url      = EXCLUDED.category_url,
                last_seen_at      = EXCLUDED.last_seen_at,
                category          = CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory       = CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                discount_type     = EXCLUDED.discount_type,
                price_current     = EXCLUDED.price_current,
                price_original    = EXCLUDED.price_original,
                currency          = EXCLUDED.currency,
                availability      = EXCLUDED.availability,
                in_stock          = EXCLUDED.in_stock,
                description       = EXCLUDED.description,
                is_isofix         = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize          = COALESCE(EXCLUDED.is_isize, products.is_isize),
                seat_group        = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_travel_system  = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_one_hand_fold  = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
                age_min_months    = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                dimensions_cm     = COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
                material          = COALESCE(EXCLUDED.material, products.material),
                weight_kg         = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
                updated_at        = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Импортируем Amazon Sellers Programme (UK) (Awin PartnerBoost datafeed)")
    print("=" * 50)

    rows = fetch_feed()
    print(f"Всего строк в фиде: {len(rows)}")

    seen = {}
    for row in rows:
        seen[row.get("merchant_product_id")] = row
    rows = list(seen.values())
    print(f"После дедупликации по merchant_product_id: {len(rows)}")

    products = [process_row(r) for r in rows]
    products = [p for p in products if p]
    print(f"После фильтрации (коляски/автокресла/молокоотсосы): {len(products)}")

    # Several Jovikids/other listings here are the exact same name at the
    # exact same price under a different ASIN — found 2026-11-11 (user
    # spotted "Available at Amazon Sellers Programme (UK), Amazon Sellers
    # Programme (UK), JoyBuy UK..." on a product page): this feed has no
    # colour/variant field at all, so these are almost certainly colour
    # variants Amazon split into separate ASINs with nothing in the title
    # to tell them apart — keeping all of them adds zero price-comparison
    # value (identical name, identical price) while inflating the "Compare
    # N prices"/"Available at" display with the same store repeated. Keep
    # just one row per (name, price) pair, first one encountered.
    seen_dup = set()
    deduped = []
    for p in products:
        dup_key = (p["name"], p["price_current"])
        if dup_key in seen_dup:
            continue
        seen_dup.add(dup_key)
        deduped.append(p)
    if len(deduped) != len(products):
        print(f"Убрано дублей (то же имя+цена, разный ASIN): {len(products) - len(deduped)}")
    products = deduped

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
