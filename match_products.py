"""Links the same physical product across different stores so the site can
show a "compare prices" block on the product page.

Deliberately conservative: matching is exact after normalization — no
fuzzy/similarity scoring. Real product names in this catalogue differ in
small, genuinely meaningless ways even for identical listings (dash
characters, trademark symbols, "Infant Car Seat" vs "Car Seat" as a
trailing descriptor for the same seat), so normalization folds those
together. But names also hide *real* differences that must not be folded
together: a standalone carrycot vs. the same model sold as "Stroller +
Carrycot", or a pushchair bundle with a different number of included
pieces — a matcher that stripped "pushchair"/"stroller" as noise words
learned this the hard way in testing (2026-09-22): it merged a £200
standalone iCandy Core 2 Carrycot with the £899 "iCandy Core 2 Stroller +
Carrycot" bundle, and similarly for Silver Cross Nia, Nuna Demi Next/Mixx
Next and Thule Urban Glide. So "pushchair"/"stroller" are deliberately
*not* stripped, and any bundle/base signal (piece counts, "+ Base",
"Travel System") gets tagged onto the key so it can only match another
listing with the same signal, not a standalone one.

Runs once, centrally, after every scraper has finished for the night —
not per-scraper logic, so the matching rule lives in one place.
"""

import html
import os
import re
import psycopg2

DB_URL = os.environ.get("DB_URL", "")

DASH_RE = re.compile(r"[–—]")  # en dash, em dash
NON_WORD_RE = re.compile(r"[^\w\s-]", re.UNICODE)
WHITESPACE_RE = re.compile(r"\s+")
TRADEMARK_RE = re.compile(r"[™®]")

# Same patterns scraper_nurserystore.py/scraper_amazon_sellersprogramme.py
# use at scrape time — needed again here because propagate_real_descriptions
# below can swap a listing's thin description for a richer one borrowed
# from elsewhere in its group, which can introduce ISOFIX/i-Size/Group
# wording that wasn't in the text these fields were originally computed
# from (found 2026-11-11: a user noticed age info visible in a borrowed
# description never made it into Specifications — is_isize/seat_group had
# been computed against the ORIGINAL thin text before the swap).
CAR_SEAT_GROUP_RE = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
CAR_SEAT_ISIZE_RE = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
CAR_SEAT_ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)
PUSHCHAIR_ONE_HAND_FOLD_RE = re.compile(r'one[- ]hand(?:ed)?\s+fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE = re.compile(r'travel system', re.IGNORECASE)
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b', re.IGNORECASE)

# Same weight/dimensions/material extraction every scraper in this repo
# carries its own copy of — added here 2026-11-11 alongside the age/spec
# recompute above, same reasoning: a swapped-in description can reveal
# any of these that the row's own original text never had.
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
WEIGHT_LIGHT_DIRECT_RE = re.compile(r'\b(?:ultra-?light|lightweight)\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_RE = re.compile(r'\bweight\s*:\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_JUST_RE = re.compile(r'\bjust\s+(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_EXCLUDE_RE = re.compile(r'(suitab|\bmax|\bchild)', re.IGNORECASE)


def extract_weight_kg(text):
    if not text:
        return None
    for rx in (WEIGHT_WEIGHS_RE, WEIGHT_LIGHT_AT_RE, WEIGHT_LIGHT_DIRECT_RE):
        m = rx.search(text)
        if m:
            return float(m.group(1))
    m = WEIGHT_BARE_RE.search(text)
    if m:
        before = text[max(0, m.start() - 25):m.start()]
        if not WEIGHT_BARE_EXCLUDE_RE.search(before):
            return float(m.group(1))
    m = WEIGHT_JUST_RE.search(text)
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

# Same "approx." allowance added to scraper_amazon_sellersprogramme.py's own
# copy of these patterns, same day, same reason — a borrowed description's
# age phrasing ("100-150 cm (approx. 3-12 years)") doesn't match the plain
# "(3-12 years)" shape these patterns elsewhere assume.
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
# Purely generic descriptor phrases — verified safe (2026-09-22): stripping
# these didn't cause any false merges in a full-catalogue spot-check for
# price spread. "Pushchair"/"Stroller" are deliberately excluded — see
# module docstring.
FILLER_RE = re.compile(r"\b(?:infant car seat|car seat)\b|\b0\+", re.IGNORECASE)
# Signals that a listing is a bundle/kit, not the standalone item - matched
# separately by piece count (so a 6-piece and a 9-piece bundle stay apart)
# or as a generic flag otherwise.
BUNDLE_SIGNAL_RE = re.compile(
    r"\bbundle\b|\btravel system\b"
    # "+ Carrycot", "+ ISOFIX Base", "+ Pebble 360 Pro2 & Base" — a "+"
    # introducing a second product, allowing up to 3 intervening words/model
    # names before the noun that actually signals a second item. Found
    # 2026-09-25: 455 live listings with a "+" weren't caught by the old
    # "+base"-only check (e.g. "CYBEX Gazelle S Pushchair + Carrycot" has no
    # bundle tag at all, one dash-difference away from wrongly matching a
    # standalone Gazelle S pushchair at the same price). Requiring one of
    # these specific nouns — not a bare "+word" — keeps "aden + anais" and
    # "DockATot Deluxe+ Dock" out (checked against the full catalogue).
    r"|\+\s*(?:[\w'-]+[\s&]+){0,3}(base|carrycot|cot|tray)\b"
    r"|\+\s*free\b"
    r"|\bwith base\b|\band base\b|&\s*base\b"
    r"|\bwith\b.{0,30}\b(car seat|cloud|aton|pipa|cabriofix|carrycot)\b"
    # Multi-packs like "WAYB Pico Perfect Pair (2-Pack)" must not collapse
    # into the same key as a single unit — a 2-pack is a different purchase
    # than one seat and shouldn't appear in the Compare prices block for a
    # single-unit listing. Added 2026-11-20 when WAYB Pico brand overrides
    # were introduced: WAYB's own store sells "(2-Pack)" and "(3-Pack)"
    # variants alongside the single Pico, and without this tag all three
    # would share the "wayb pico" key and trip the same-store conflict guard.
    r"|\(\d+\s*-?\s*pack\b",
    re.IGNORECASE,
)
PIECE_COUNT_RE = re.compile(r"\((\d+)\s*piece", re.IGNORECASE)

# Targeted exception to the "exact after normalization" rule above, added
# 2026-11-11 when Amazon Sellers Programme (UK) was re-added as a Jovikids
# source alongside the existing JoyBuy UK listings: JoyBuy's own titles are
# long SEO-style descriptions ("Jovikids Ayla One-Hand Fold Pushchair
# Shock-absorbing Lightweight Stroller from Birth to 4 Years, Travel
# Buggy..."), Amazon's are short model names ("Jovikids Ayla One-Hand Fold
# Pushchair, Shock-Absorbing") — genuinely the same physical product, but
# normalize()'s usual exact-match-after-cleanup never collapses them, so
# without this they'd sit as two disconnected listings instead of feeding
# the "Compare prices" block (the whole reason Amazon was re-added). Scoped
# strictly to brand == "Jovikids" and a short fixed list of known models —
# NOT a general fuzzy-matching fallback (this module's docstring explains
# why that's dangerous), just a brand-specific lookup table, same spirit as
# the bundle-signal special-casing above. "ayla twins" is checked before
# the bare "ayla" alternative so the double pushchair doesn't collapse into
# the single.
#
# Colour IS folded into the key via the optional `colour` param (added
# 2026-11-12) — an earlier version of this comment called colour
# "deliberately not part of the key," reasoning every real pairing had
# exactly one listing per store so there was nothing to disambiguate. That
# turned out false in practice: Amazon lists the Ayla and Ayla Twins models
# as TWO separate ASINs each (different colours, confirmed by downloading
# and viewing each ASIN's own photo — "Jovikids Ayla ... Shock-Absorbing"
# never mentions colour in the name at all), and a same-store-conflict
# guard elsewhere in this file correctly caught the resulting ambiguity but
# could only drop the whole conflicted store, not resolve it — which also
# orphaned JoyBuy's own single, genuinely-matching row. Checking by price
# (does store A's ambiguous row cost the same as store B's row?) was
# tried first and is NOT reliable: JoyBuy's own Ayla Twins photo turned out
# to be black, matching Amazon's black £349 ASIN, not the light £269.99
# one its price sits closer to — price and colour are independent here.
# subtitle (this codebase's existing colour-storage column, populated by
# scraper_amazon_sellersprogramme.py's own name-based extraction for rows
# that DO state a colour) is the only correct signal, used when present;
# when colour is unknown (subtitle is empty on one or both sides, as for
# Leon/Rober+, where neither store's name mentions a colour at all), the
# key is left exactly as before — colour-blind, matching on model name
# alone — so this change doesn't regress the two pairs that already worked.
JOVIKIDS_MODEL_RE = re.compile(
    r"jovikids\s+(ayla\s+twins|ayla|rober\+|leon|ranger\s*2|ranger\s*tt|ohho\+)",
    re.IGNORECASE,
)

# Same brand-specific-lookup-table approach as Jovikids above, applied to
# US brands where Strolleria (the only multi-brand US retailer) appends
# product-type words the brand's own D2C store omits, or uses different
# marketing descriptors for the same physical product.
#
# UPPAbaby (added 2026-11-20): Strolleria uses full titles like "UPPAbaby
# Cruz V3 Stroller" and "UPPAbaby Vista V3 Convertible Stroller"; UPPAbaby's
# own store uses short model names "Cruz V3" and "Vista V3". After normal
# normalization these never share a key. The fix: for any non-bundle UPPAbaby
# listing, extract just "uppababy {model}" and discard the trailing
# descriptor. Versioned forms (V3, V2) are matched before bare names so
# "minu v3" and "minu duo" don't both collapse to "minu". Bundles are
# already tagged by BUNDLE_SIGNAL_RE (which runs before this override) so
# "Vista & RumbleSeat Bundle" gets __bundle and never reaches this branch.
UPPABABY_MODEL_RE = re.compile(
    r"uppababy\s+"
    r"(vista\s+v[23]|cruz\s+v[23]|minu\s+duo|minu\s+v[23]|minu"
    r"|mesa\s+v[23]|mesa|aria\s+v[23]|aria|alta\s+v[23]|alta"
    r"|ridge\s+v[23]|ridge|ciro\s+v[23]|ciro|remi\s+v[23]|remi"
    r"|rove|kona|g-?luxe|vista|cruz)",
    re.IGNORECASE,
)

# WAYB (added 2026-11-20): Strolleria lists the Pico as "WAYB Pico
# Forward-Facing Car Seat"; WAYB's own store uses "Pico™ Portable Car Seat".
# Different marketing descriptors ("Forward-Facing" vs "Portable") mean
# even after FILLER_RE strips "car seat" the keys diverge. Extracting just
# "wayb pico" from either collapses them to the same key. WAYB bundles
# contain "Bundle" in the name → caught by BUNDLE_SIGNAL_RE → safe.
WAYB_MODEL_RE = re.compile(r"wayb\s+(pico)", re.IGNORECASE)

# Silver Cross US (added 2026-11-20): Strolleria and Silver Cross's own US
# store use different adjectives for the same model — "Breez Modular Stroller"
# vs "Breez Compact Stroller", "Nia Compact Travel Stroller" vs "Nia Compact
# Folding Travel Stroller", "Wave 3 Single-to-Double Stroller" vs "Wave 3
# Stroller". After normal normalization these never share a key.
#
# Safety verification done manually before adding this override (2026-11-20):
# queried price_current for both stores' Silver Cross products — every pair
# had identical prices to the cent ($849.99, $329.99, $469.99, $1699.99,
# $4999.99), confirming they're the same physical SKU. Bassinets and strollers
# are kept distinct by retaining the product-type word at the end of the key
# ("silver cross breez stroller" ≠ "silver cross breez bassinet"), so a
# "Breez Compact Stroller" can never merge with a "Breez Compact Bassinet"
# even though both share the "breez" model name.
#
# The regex extracts "silver cross {model}" and separately captures the
# product-type word (stroller/bassinet/cot). If neither is found in the
# text the override is skipped and normal normalization runs instead
# (handles Reef AL Giallo which Silver Cross US lists without "Stroller").
SILVER_CROSS_MODEL_RE = re.compile(
    r"silver\s+cross\s+(breez|clic|cove\s+2|nia|reef\s+2|wave\s+[23]|jet)"
    r".*?\b(stroller|bassinet|cot)\b",
    re.IGNORECASE | re.DOTALL,
)


# Listings kept out of "Compare prices" by hand: same normalized name as
# another store, but the price gap suggests a different version/kit and we
# couldn't confirm it is the same item (2026-12-14 audit). Remove an id once
# it is verified as the same product.
NEVER_MATCH_IDS = {
    "amazonsellers-5400_B0GS5L3HZK",  # Jovikids Rober+ £89 vs JoyBuy £159.99
    "amazonsellers-5400_B0GQLKVGQM",  # Jovikids Ranger TT £99 vs JoyBuy £159.99
    "9850345488670",                  # ANB Baby UPPAbaby Aria V2 $449.99 vs $399.99 elsewhere
    "pramworld-123200",               # Pramworld Vardo Carrycot Noir £49 vs £119.40 (ex-display?)
}


def normalize(brand, name, colour=None, market=None):
    # Some scrapers (Pramworld, 299 live listings as of 2026-09-25) don't
    # decode HTML entities out of the raw page text, so "&amp;" reaches this
    # function instead of "&". Left undecoded, "&amp; Base" doesn't match
    # BUNDLE_SIGNAL_RE's "&\s*base\b" (no bundle tag applied — a bundle
    # listing wrongly looks standalone, at direct risk of the false-merge
    # this module exists to avoid), and NON_WORD_RE below strips just the
    # "&" and ";", leaving a stray "amp" word token in the key, so the same
    # product decoded a different way at another store silently gets a
    # different normalized key and never matches at all. Decode first, for
    # every store, not just Pramworld — cheap and correct either way.
    brand = html.unescape((brand or "").strip())
    name = html.unescape((name or "").strip())
    # Normalize brand for key purposes: strip trailing " UK" / " UK UK" (brand
    # D2C Shopify stores often have vendor = "Ickle Bubba UK") and leading
    # "The " ("The Little Green Sheep" vs "Little Green Sheep" at retailers).
    brand_raw = brand  # original, before normalization
    brand = re.sub(r'(?i)(\s+UK)+$', '', brand).strip()
    brand = re.sub(r'(?i)^The\s+', '', brand).strip()
    # If the name already repeats the brand ("Cybex Cloud G3 i-Size..."),
    # don't prefix it again — some stores' own titles already include the
    # brand, others (a brand's own D2C site, e.g. Cybex UK's "Cloud G3 -
    # Magic Black") never do. When the stored brand differs from the
    # normalized one (e.g. "Ickle Bubba UK" → "Ickle Bubba"), replace the
    # original prefix with the normalized one so the key doesn't include the
    # " UK" suffix that was stripped above.
    name_lower = name.lower()
    if brand and name_lower.startswith(brand.lower() + " "):
        text = name
    elif brand_raw.lower() != brand.lower() and name_lower.startswith(brand_raw.lower() + " "):
        text = brand + name[len(brand_raw):]
    else:
        text = f"{brand} {name}"

    # Strip TM/® and lowercase early so both bundle detection and brand
    # model overrides below operate on the same cleaned text.

    text = TRADEMARK_RE.sub("", text)
    text = text.lower()
    text = DASH_RE.sub("-", text)
    # Collapse compound-word hyphens so stores that differ only in
    # hyphenation (auto-fold vs autofold, i-size vs isize) produce the
    # same key. Applied after DASH_RE (em/en → regular hyphen) and before
    # BUNDLE_SIGNAL_RE so bundle patterns are unaffected.
    text = re.sub(r'(?<=[a-z0-9])-(?=[a-z0-9])', '', text)

    piece_match = PIECE_COUNT_RE.search(text)
    if piece_match:
        bundle_tag = f"__bundle{piece_match.group(1)}"
    elif BUNDLE_SIGNAL_RE.search(text):
        bundle_tag = "__bundle"
    else:
        bundle_tag = ""

    # Brand-specific model overrides — only applied to non-bundle listings
    # (bundles are already tagged above and must stay distinct). Each brand
    # extracts a canonical "brand model" key that ignores trailing
    # product-type descriptors and retailer-added adjectives.
    if not bundle_tag:
        brand_lower = (brand or "").strip().lower()
        if brand_lower == "jovikids":
            model_match = JOVIKIDS_MODEL_RE.search(text)
            if model_match:
                model_key = WHITESPACE_RE.sub(" ", NON_WORD_RE.sub(
                    "", model_match.group(0)
                )).strip()
                colour_key = (colour or "").strip().lower()
                return f"{model_key}|{colour_key}" if colour_key else model_key
        elif brand_lower == "uppababy":
            model_match = UPPABABY_MODEL_RE.search(text)
            if model_match:
                raw = f"uppababy {model_match.group(1)}"
                return WHITESPACE_RE.sub(" ", NON_WORD_RE.sub("", raw)).strip()
        elif brand_lower == "wayb":
            model_match = WAYB_MODEL_RE.search(text)
            if model_match:
                return WHITESPACE_RE.sub(" ", NON_WORD_RE.sub(
                    "", model_match.group(0)
                )).strip()
        elif brand_lower == "silver cross" and market == "US":
            model_match = SILVER_CROSS_MODEL_RE.search(text)
            if model_match:
                raw = f"silver cross {model_match.group(1)} {model_match.group(2)}"
                return WHITESPACE_RE.sub(" ", NON_WORD_RE.sub("", raw)).strip()

    text = FILLER_RE.sub(" ", text)
    text = NON_WORD_RE.sub("", text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text + bundle_tag


def propagate_pushchair_age_signals(cur):
    """A store's own page not stating "suitable from birth"/an age range
    doesn't mean the product isn't — it just means that one listing has no
    signal. Within a product_group_key (the same physical product matched
    across stores, computed above), if ANY store's listing has a known
    is_from_birth/age_min_months, every other listing of that same product
    should read the same way instead of "unknown" just because its own
    store happened not to document it. Found 2026-10-16: fixed 53 rows on
    the first manual run of this logic; wired in here so newly-matched
    groups keep benefiting from it every night, not just once.
    Pushchairs-only — is_from_birth/age_min_months mean something different
    (or nothing) outside that category."""
    cur.execute(
        "SELECT product_group_key, id, is_from_birth, age_min_months FROM products "
        "WHERE category = 'Pushchairs' AND product_group_key IS NOT NULL AND in_stock = true"
    )
    rows = cur.fetchall()
    groups = {}
    for key, id_, is_from_birth, age in rows:
        groups.setdefault(key, []).append((id_, is_from_birth, age))

    age_updates = 0
    flag_updates = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        known_age = next((age for _, _, age in members if age is not None), None)
        known_from_birth = any(fb is True for _, fb, _ in members)
        if known_age is None and not known_from_birth:
            continue
        unknown_ids = [id_ for id_, fb, age in members if fb is None and age is None]
        if not unknown_ids:
            continue
        if known_age is not None:
            cur.execute(
                "UPDATE products SET age_min_months = %s WHERE id = ANY(%s)",
                (known_age, unknown_ids),
            )
            age_updates += cur.rowcount
        elif known_from_birth:
            cur.execute(
                "UPDATE products SET is_from_birth = true WHERE id = ANY(%s)",
                (unknown_ids,),
            )
            flag_updates += cur.rowcount

    if age_updates or flag_updates:
        print(f"Перенесено известного возраста между магазинами: "
              f"age_min_months +{age_updates}, is_from_birth +{flag_updates}")


def _normalize_for_echo_check(text):
    return WHITESPACE_RE.sub(" ", (text or "").strip().lower())


# scraper_amazon_sellersprogramme.py's build_fallback_description() always
# produces one of these exact shapes when the feed gives no real copy at
# all. Needed here too, not just the plain name-echo check below — found
# 2026-11-12: the real nightly run re-scraped and overwrote a description
# this function had already enriched the night before (the scraper's own
# upsert always takes EXCLUDED.description unconditionally, by design —
# a store's latest copy should win over a stale one), regenerating the
# thin fallback again, but the OLD "is this just a name-echo" check never
# recognised the FALLBACK text as thin (it isn't literally the product's
# name), so this function silently stopped re-enriching it on every run
# after the first. A user noticed a product they'd seen with a real
# borrowed description the day before had reverted to "Jovikids car seat.
# Fits using ISOFIX." the next day.
THIN_FALLBACK_DESC_RE = re.compile(
    r"^[\w&+'\s-]+ (car seat|pushchair)\.(\s|$)|^electric breast pump from [\w&+'\s-]+\.?$",
    re.IGNORECASE,
)


def _is_thin_description(desc, name):
    if not desc:
        return False
    if _normalize_for_echo_check(desc) == _normalize_for_echo_check(name):
        return True
    stripped = desc.strip()
    # The regex alone isn't a tight enough net — found 2026-11-12 testing
    # against 1000 real descriptions: it also matched genuine, rich
    # copy that happens to describe a car seat/pushchair in its very
    # first sentence ("Keep your growing child comfortable... with the
    # CYBEX Solution S i-Size Car Seat. This high-back booster..."),
    # since "[\w&+'\s-]+" doesn't care how many words come before "car
    # seat." A real description runs to a full paragraph; every actual
    # fallback this generates stays under ~60 characters total, so a
    # length cap closes the gap without needing the regex itself to be
    # any more precise about what counts as "just a brand name."
    if len(stripped) > 80:
        return False
    return bool(THIN_FALLBACK_DESC_RE.match(stripped))


def propagate_real_descriptions(cur):
    """Some feeds (Amazon Sellers Programme (UK) via Awin, found 2026-11-11
    when a user asked why Jovikids products read so thin) supply no real
    description at all — their own `description` column is just the
    product's own name repeated verbatim, not actual copy. Within a
    product_group_key (the same physical product matched across stores),
    if ANY listing has a genuine, longer description, every other listing
    of that same product that's just echoing its own name (or the
    scraper's own thin templated fallback, see THIN_FALLBACK_DESC_RE)
    should show that real description instead — same "borrow a known-good
    signal across an already-matched group" idea as
    propagate_pushchair_age_signals above, applied to description instead
    of age. Only ever copies an existing description from one real store's
    own listing — never invents text."""
    cur.execute(
        "SELECT product_group_key, id, name, description, category FROM products "
        "WHERE product_group_key IS NOT NULL AND in_stock = true"
    )
    rows = cur.fetchall()
    groups = {}
    for key, id_, name, description, category in rows:
        groups.setdefault(key, []).append((id_, name, description, category))

    updated = 0
    spec_updated = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        echoing = [
            (id_, name, category) for id_, name, desc, category in members
            if _is_thin_description(desc, name)
        ]
        if not echoing:
            continue
        real_descriptions = [
            desc for id_, name, desc, category in members
            if desc and not _is_thin_description(desc, name)
        ]
        if not real_descriptions:
            continue
        best_description = max(real_descriptions, key=len)
        echoing_ids = [id_ for id_, name, category in echoing]
        cur.execute(
            "UPDATE products SET description = %s WHERE id = ANY(%s)",
            (best_description, echoing_ids),
        )
        updated += cur.rowcount

        # The swapped-in description can mention ISOFIX/i-Size/Group/
        # travel-system/one-hand-fold wording the row's OWN original (now
        # discarded) description never had — these fields were computed
        # from that stale text at scrape time, so recompute them from the
        # new text for just the rows whose description actually changed.
        for id_, name, category in echoing:
            text_for_specs = f"{name} {best_description}"
            age = extract_age_min_months(text_for_specs)
            dims = extract_dimensions_cm(text_for_specs)
            material = extract_material(text_for_specs)
            if category == "Car Seats":
                group_match = CAR_SEAT_GROUP_RE.search(text_for_specs)
                cur.execute(
                    "UPDATE products SET is_isofix = %s, is_isize = %s, "
                    "seat_group = COALESCE(%s, seat_group), "
                    "age_min_months = COALESCE(%s, age_min_months), "
                    "dimensions_cm = COALESCE(%s, dimensions_cm), "
                    "material = COALESCE(%s, material) WHERE id = %s",
                    (
                        bool(CAR_SEAT_ISOFIX_RE.search(text_for_specs)),
                        bool(CAR_SEAT_ISIZE_RE.search(text_for_specs)),
                        f"Group {group_match.group(1)}" if group_match else None,
                        age, dims, material,
                        id_,
                    ),
                )
                spec_updated += cur.rowcount
            elif category == "Pushchairs":
                weight = extract_weight_kg(text_for_specs)
                cur.execute(
                    "UPDATE products SET is_one_hand_fold = %s, is_travel_system = %s, "
                    "is_cabin_approved = COALESCE(%s, is_cabin_approved), "
                    "age_min_months = COALESCE(%s, age_min_months), "
                    "dimensions_cm = COALESCE(%s, dimensions_cm), "
                    "material = COALESCE(%s, material), "
                    "weight_kg = COALESCE(%s, weight_kg) WHERE id = %s",
                    (
                        bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text_for_specs)),
                        bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text_for_specs)),
                        bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text_for_specs)) or None,
                        age, dims, material, weight,
                        id_,
                    ),
                )
                spec_updated += cur.rowcount
            elif category == "Nursing & Feeding" and material:
                cur.execute(
                    "UPDATE products SET material = COALESCE(%s, material) WHERE id = %s",
                    (material, id_),
                )
                spec_updated += cur.rowcount

    if updated:
        print(f"Подставлено настоящее описание вместо эхо-названия: {updated}")
    if spec_updated:
        print(f"Пересчитано ISOFIX/i-Size/Group/travel-system из нового описания: {spec_updated}")


def extract_pushchair_weights(cur):
    """Fill weight_kg for pushchair products that have a real description but
    no weight yet — these are skipped by propagate_real_descriptions (which
    only runs the spec-update path for thin-description rows that received a
    borrowed description). Runs on all in-stock Pushchairs with weight_kg NULL."""
    cur.execute(
        "SELECT id, name, description FROM products "
        "WHERE category = 'Pushchairs' AND in_stock = true AND weight_kg IS NULL "
        "AND description IS NOT NULL AND description != ''"
    )
    rows = cur.fetchall()
    updated = 0
    for id_, name, description in rows:
        weight = extract_weight_kg(f"{name} {description}")
        if weight is not None:
            cur.execute(
                "UPDATE products SET weight_kg = %s WHERE id = %s AND weight_kg IS NULL",
                (weight, id_),
            )
            updated += cur.rowcount
    if updated:
        print(f"Извлечён вес из описания для коляски: {updated}")


def extract_carseat_specs(cur):
    """Fill is_isofix, is_isize, seat_group for car seat products that have a
    real description but no specs yet — same gap as extract_pushchair_weights:
    propagate_real_descriptions only runs the spec-update path for thin-
    description rows, so D2C brand stores with their own good descriptions
    never get these extracted."""
    cur.execute(
        "SELECT id, name, description FROM products "
        "WHERE category = 'Car Seats' AND in_stock = true "
        "AND description IS NOT NULL AND description != '' "
        "AND is_isofix IS NOT TRUE AND is_isize IS NOT TRUE AND seat_group IS NULL"
    )
    rows = cur.fetchall()
    updated = 0
    for id_, name, description in rows:
        text = f"{name} {description}"
        is_isofix = bool(CAR_SEAT_ISOFIX_RE.search(text))
        is_isize = bool(CAR_SEAT_ISIZE_RE.search(text))
        group_match = CAR_SEAT_GROUP_RE.search(text)
        seat_group = f"Group {group_match.group(1)}" if group_match else None
        age = extract_age_min_months(text)
        if is_isofix or is_isize or seat_group or age:
            cur.execute(
                "UPDATE products SET "
                "is_isofix = CASE WHEN %s THEN true ELSE is_isofix END, "
                "is_isize  = CASE WHEN %s THEN true ELSE is_isize END, "
                "seat_group = COALESCE(%s, seat_group), "
                "age_min_months = COALESCE(%s, age_min_months) "
                "WHERE id = %s",
                (is_isofix, is_isize, seat_group, age, id_),
            )
            updated += cur.rowcount
    if updated:
        print(f"Извлечены спеки (ISOFIX/i-Size/Group) из описания для автокресел: {updated}")


def main():
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    cur.execute(
        "SELECT id, brand, name, source_store, market, subtitle FROM products "
        "WHERE brand IS NOT NULL AND brand != '' AND in_stock = true "
        "AND external_id <> ALL(%s)",
        (sorted(NEVER_MATCH_IDS),),
    )
    rows = cur.fetchall()
    print(f"Товаров с брендом и в наличии: {len(rows)}")

    # Grouped per-market, not just per normalized brand+name: a US and a UK
    # store can legitimately share an identical brand+name (e.g. "Silver
    # Cross" sells in both), and without this they'd be matched into one
    # product_group_key — the site's "Compare prices" block would then mix
    # USD and GBP listings under a single price range with no currency
    # distinction. Cross-market matching isn't a feature that exists yet
    # (see project_babylist_us_expansion memory), so the market is folded
    # into the stored key itself, not just used as a filter — that's what
    # actually keeps the two groups from colliding downstream, since
    # product-details.html/compare.html resolve a group by looking up every
    # row sharing that exact key text.
    groups = {}
    for id_, brand, name, store, market, colour in rows:
        key = f"{market}:{normalize(brand, name, colour, market=market)}"
        groups.setdefault(key, []).append((id_, store))

    # Safety net found 2026-11-12 (user noticed clicking a £225 "Available
    # at Amazon" row from a page showing a light-coloured £159 pushchair
    # led to a genuinely different, black pushchair on Amazon's own site):
    # the Jovikids brand override in normalize() keys purely on model name
    # (no colour signal exists in this feed), so Amazon's own TWO separate
    # ASINs for the same model at two different prices — almost certainly
    # two different colour variants Amazon splits into separate SKUs —
    # both matched the same simplified key and got merged not just with
    # JoyBuy's genuine light-coloured duplicate, but with EACH OTHER. One
    # store contributing 2+ DIFFERENT rows to the same group is itself the
    # tell: a store doesn't normally list the identical physical item
    # twice at two different prices, so this is evidence of unconfirmed
    # colour variants, not a safe duplicate. The compare-prices UI shows
    # no per-row photo (just store name + price), so a reader has zero way
    # to notice the mismatch before clicking through — this can't be left
    # to a caveat, the grouping itself has to not do this. Any store
    # tripping this check is dropped from the group entirely (not just
    # trimmed to one row) since we have no way to know which, if either,
    # of its rows is the real match.
    #
    # Known imprecision, flagged rather than hidden (2026-11-12, user
    # pushed back on the "same store = different items" assumption): for
    # a true marketplace like Amazon, "source_store" really means "Amazon
    # Sellers Programme (UK)" as a whole, not one seller — two DIFFERENT
    # third-party sellers legitimately competing on price for the exact
    # same ASIN/colour is completely normal and would ALSO trip this
    # check, even though that pair is a perfectly safe, genuine duplicate.
    # The Awin feed carries a `colour` column in principle but it's blank
    # for every Jovikids row checked (2026-11-12) — there's no actual
    # per-row colour signal to tell the two cases apart automatically.
    # This function can't currently distinguish "two sellers, same
    # colour" from "two ASINs, two colours" — it biases toward the safer
    # failure mode (missing a real match) rather than the dangerous one
    # (showing a reader the wrong colour with no photo in the compare
    # list to catch it), accepting some false negatives on genuine same-
    # store duplicates as the cost. The two real cases this has caught so
    # far (Jovikids Ayla, Ayla Twins) were manually verified by fetching
    # and viewing each row's own photo — both pairs really were two
    # different colours, not two sellers of one colour — but that
    # verification was done by hand, not by this function.
    matched_ids = []
    matched_key_by_id = {}
    for key, entries in groups.items():
        store_counts = {}
        for _, store in entries:
            store_counts[store] = store_counts.get(store, 0) + 1
        conflicted_stores = {store for store, n in store_counts.items() if n > 1}
        clean_entries = [(id_, store) for id_, store in entries if store not in conflicted_stores]
        if conflicted_stores:
            print(f"  Пропущено (несколько товаров одного магазина в группе '{key}'): "
                  f"{', '.join(conflicted_stores)}")

        stores = {store for _, store in clean_entries}
        if len(stores) < 2:
            continue
        for id_, _ in clean_entries:
            matched_ids.append(id_)
            matched_key_by_id[id_] = key

    print(f"Групп с пересечением магазинов: "
          f"{len({k for k in matched_key_by_id.values()})}")
    print(f"Товаров, попавших в группу: {len(matched_ids)}")

    all_ids = [id_ for id_, _, _, _, _, _ in rows]
    unmatched_ids = [i for i in all_ids if i not in matched_key_by_id]

    if unmatched_ids:
        cur.execute(
            "UPDATE products SET product_group_key = NULL WHERE id = ANY(%s) "
            "AND product_group_key IS NOT NULL",
            (unmatched_ids,),
        )
        print(f"Сброшено устаревших групп: {cur.rowcount}")

    if matched_ids:
        # group updates by key so each UPDATE sets one literal key value
        by_key = {}
        for id_, key in matched_key_by_id.items():
            by_key.setdefault(key, []).append(id_)
        updated = 0
        for key, ids in by_key.items():
            cur.execute(
                "UPDATE products SET product_group_key = %s WHERE id = ANY(%s)",
                (key, ids),
            )
            updated += cur.rowcount
        print(f"Обновлено товаров с новой/подтверждённой группой: {updated}")

    cur.execute(
        "UPDATE products SET product_group_key = NULL "
        "WHERE product_group_key IS NOT NULL AND external_id = ANY(%s)",
        (sorted(NEVER_MATCH_IDS),),
    )
    if cur.rowcount:
        print(f"Сброшено групп у исключённых вручную: {cur.rowcount}")

    # also clear group keys on any now out-of-stock/unbranded rows that
    # might still carry a stale value from a previous run
    cur.execute(
        "UPDATE products SET product_group_key = NULL "
        "WHERE product_group_key IS NOT NULL "
        "AND (brand IS NULL OR brand = '' OR in_stock = false)"
    )
    if cur.rowcount:
        print(f"Сброшено групп у товаров не в наличии/без бренда: {cur.rowcount}")

    conn.commit()

    propagate_pushchair_age_signals(cur)
    conn.commit()

    propagate_real_descriptions(cur)
    conn.commit()

    extract_pushchair_weights(cur)
    conn.commit()

    extract_carseat_specs(cur)
    conn.commit()

    cur.close()
    conn.close()
    print("Готово.")


if __name__ == "__main__":
    main()
