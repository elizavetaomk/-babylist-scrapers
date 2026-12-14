"""Shared spec-extraction helpers for all Shopify/scraper scrapers.

Import with:
    from scraper_specs import (
        extract_age_min_months, extract_weight_kg, extract_dimensions_cm,
        extract_material, extract_car_seat_specs, extract_pushchair_flags,
    )

Each function takes a plain-text string and returns the extracted value or
None/False if nothing matched.
"""

import re

# ---------------------------------------------------------------------------
# Age
# ---------------------------------------------------------------------------
AGE_BIRTH_RE       = re.compile(r'\bfrom\s+(?:newborn|birth)\b|\bnewborns?\b', re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE  = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE  = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)


def extract_age_min_months(text):
    if not text:
        return None
    t = text.lower()
    if AGE_BIRTH_RE.search(t):
        return 0
    for rx, mult in (
        (AGE_FROM_MONTHS_RE, 1), (AGE_PLUS_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PLUS_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
    return None


# ---------------------------------------------------------------------------
# Weight (pushchairs / furniture)
# ---------------------------------------------------------------------------
WEIGHT_PRODUCT_RE      = re.compile(r'\bproduct\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_WEIGHS_RE       = re.compile(r'\bweigh(?:s|ing)?\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_LIGHT_AT_RE     = re.compile(r'\b(?:ultra-?light|lightweight)\s+at\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_LIGHT_DIRECT_RE = re.compile(r'\b(?:ultra-?light|lightweight)\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_CHASSIS_RE      = re.compile(r'\bchassis\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_FRAME_RE        = re.compile(r'\bframe\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_UNIT_RE         = re.compile(r'\bunit\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_RE         = re.compile(r'\bweight\s*:\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_JUST_RE         = re.compile(r'\b(?:just|only)\s+(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_EXCLUDE_RE = re.compile(r'(suitab|\bmax|\bchild)', re.IGNORECASE)


def extract_weight_kg(text):
    if not text:
        return None
    for rx in (WEIGHT_PRODUCT_RE, WEIGHT_WEIGHS_RE, WEIGHT_LIGHT_AT_RE,
               WEIGHT_LIGHT_DIRECT_RE, WEIGHT_CHASSIS_RE, WEIGHT_FRAME_RE, WEIGHT_UNIT_RE):
        m = rx.search(text)
        if m:
            return float(m.group(1))
    for rx in (WEIGHT_BARE_RE, WEIGHT_JUST_RE):
        m = rx.search(text)
        if m:
            before = text[max(0, m.start() - 25):m.start()]
            if not WEIGHT_BARE_EXCLUDE_RE.search(before):
                return float(m.group(1))
    return None


# ---------------------------------------------------------------------------
# Dimensions
# ---------------------------------------------------------------------------
DIM3_RE = re.compile(
    r'(?:[LW]\s*)?(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*'
    r'(?:[WD]\s*)?(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*'
    r'(?:H\s*)?(\d{2,3}(?:\.\d+)?)\s*cm\b',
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


# ---------------------------------------------------------------------------
# Material
# ---------------------------------------------------------------------------
MATERIAL_PATTERNS = [
    (re.compile(r'organic cotton', re.IGNORECASE), 'Organic Cotton'),
    (re.compile(r'faux leather',   re.IGNORECASE), 'Faux Leather'),
    (re.compile(r'stainless steel',re.IGNORECASE), 'Stainless Steel'),
    (re.compile(r'leather',        re.IGNORECASE), 'Leather'),
    (re.compile(r'bamboo',         re.IGNORECASE), 'Bamboo'),
    (re.compile(r'terry',          re.IGNORECASE), 'Terry Cotton'),
    (re.compile(r'muslin',         re.IGNORECASE), 'Muslin'),
    (re.compile(r'corduroy',       re.IGNORECASE), 'Corduroy'),
    (re.compile(r'velvet',         re.IGNORECASE), 'Velvet'),
    (re.compile(r'fleece',         re.IGNORECASE), 'Fleece'),
    (re.compile(r'canvas',         re.IGNORECASE), 'Canvas'),
    (re.compile(r'linen',          re.IGNORECASE), 'Linen'),
    (re.compile(r'jersey',         re.IGNORECASE), 'Jersey Cotton'),
    (re.compile(r'wool',           re.IGNORECASE), 'Wool'),
    (re.compile(r'cotton',         re.IGNORECASE), 'Cotton'),
    (re.compile(r'silicone',       re.IGNORECASE), 'Silicone'),
    (re.compile(r'\bwood(en)?\b',  re.IGNORECASE), 'Wood'),
    (re.compile(r'plush',          re.IGNORECASE), 'Plush'),
    (re.compile(r'polyester',      re.IGNORECASE), 'Polyester'),
    (re.compile(r'plastic',        re.IGNORECASE), 'Plastic'),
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


# ---------------------------------------------------------------------------
# Car seat specs
# ---------------------------------------------------------------------------
CAR_SEAT_GROUP_RE  = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
CAR_SEAT_ISIZE_RE  = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
CAR_SEAT_ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)
CAR_SEAT_HEIGHT_RE = re.compile(r'\b(\d{2,3})\s*(?:to|-|–)\s*(\d{2,3})\s*cm\b', re.IGNORECASE)
CAR_SEAT_WEIGHT_RE = re.compile(r'(?:up to|max\.?|maximum)\s*(\d{1,2})\s*kg', re.IGNORECASE)


def extract_car_seat_specs(text):
    """Returns (seat_group, is_isofix, is_isize). All None/False if nothing found."""
    if not text:
        return None, False, False
    is_isize  = bool(CAR_SEAT_ISIZE_RE.search(text))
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
    return seat_group, is_isofix, is_isize


# ---------------------------------------------------------------------------
# Pushchair flags
# ---------------------------------------------------------------------------
PUSHCHAIR_FROM_BIRTH_RE  = re.compile(
    r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn'
    r'|180\s*°?\s*(?:lie\s*flat|recline)',
    re.IGNORECASE)
PUSHCHAIR_ONE_HAND_FOLD_RE  = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE  = re.compile(
    r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system compatible',
    re.IGNORECASE)
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(
    r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b',
    re.IGNORECASE)
PUSHCHAIR_SKIP_SUBCATS = {"Carrycots", "Footmuffs"}


def extract_pushchair_flags(text, subcategory=None):
    """Returns (is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved).
    All None if text empty or subcategory is an accessory (Carrycots/Footmuffs)."""
    if not text or subcategory in PUSHCHAIR_SKIP_SUBCATS:
        return None, None, None, None
    return (
        bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None,
        bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None,
        bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None,
        bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None,
    )
